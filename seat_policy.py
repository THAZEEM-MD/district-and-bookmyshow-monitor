"""Movie-specific seat-row eligibility shared by scanners and confirmation."""

import re


def release_minimum(row, day, default):
    title = re.sub(r'[^a-z0-9]+', '', row.get('movie', '').casefold())
    if (
        row.get('venue_code') == 'DISTRICT-PVPZ'
        and title == 'dunepartthree'
        and 'IMAX' in row.get('format', '').upper()
        and str(day) >= '2026-12-16'
    ):
        return 1
    return default


def monitored_rows(row, default='ABCDEFG'):
    if (
        row.get('venue_code') in {'PVPZ', 'INPR', 'DISTRICT-PVPZ', 'DISTRICT-PHOENIX'}
        and re.search(r'\bdune\b', row.get('movie', ''), re.IGNORECASE)
        and 'IMAX' in row.get('format', '').upper()
    ):
        return 'ABCDEFGH'
    return default
