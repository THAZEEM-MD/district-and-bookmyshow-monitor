"""Compact Telegram HTML shared by seat-release alerts on both platforms."""

import re
from collections import defaultdict
from datetime import datetime
from html import escape


def seat_ranges(labels):
    rows = defaultdict(set)
    other = set()
    for label in labels:
        match = re.fullmatch(r'([A-Za-z]+)\s*(\d+)', str(label).strip())
        if match:
            rows[match[1].upper()].add(int(match[2]))
        else:
            other.add(str(label))
    groups = []
    for row in sorted(rows):
        numbers = sorted(rows[row])
        first = last = numbers[0]
        for number in numbers[1:] + [None]:
            if number is not None and number == last + 1:
                last = number
                continue
            groups.append(
                (
                    f'{row}{first}' if first == last else f'{row}{first}–{row}{last}',
                    last - first + 1,
                )
            )
            first = last = number
    groups.extend((label, 1) for label in sorted(other))
    summary = ', '.join(label for label, _ in groups[:40])
    remaining = sum(count for _, count in groups[40:])
    return summary + (f' … and {remaining} more' if remaining else '')


def seat_alert(row, day, labels, district=False):
    venue = row.get('seat_venue_label') or (
        'PVR Sathyam' if row.get('venue_code') == 'PVSR' else 'PVR Palazzo'
    )
    screen = row.get('screen') or ('SATHYAM' if row.get('venue_code') == 'PVSR' else 'IMAX')
    # Match the reference's concise IMAX venue label, keeping other auditorium
    # names intact (notably Sathyam's exact main screen).
    if 'IMAX' in row.get('format', '').upper():
        screen = 'IMAX'
    date = datetime.strptime(str(day), '%Y-%m-%d')
    date_label = f'{date:%a}, {date.day} {date:%b %Y}'
    platform = '🟣 District' if district else '🔴 BookMyShow'
    return (
        f'🎬 <b>{escape(row["movie"])}</b>\n'
        f'📍 <b>{escape(venue)} ({escape(screen)})</b>\n\n'
        f'🔔 <b>Seats now available</b>\n{platform}\n\n'
        f'🗓 <b>{date_label}</b>\n'
        f'🪑 {escape(seat_ranges(labels))}\n'
        f'🕘 <code>{escape(row["showtime"])}</code> '
        f'<a href="{escape(row["booking_url"], quote=True)}">Book</a>'
    )
