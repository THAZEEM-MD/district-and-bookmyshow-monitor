"""Shared BMS request serialization and persistent DNS-outage circuit breaker."""

import logging
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

BMS_HOSTS = ('in.bookmyshow.com', 'services-in.bookmyshow.com')
INDEPENDENT_HOST = 'example.com'


class DNSPaused(RuntimeError):
    """Abort this batch; a later worker cycle will probe before resuming."""


def is_dns_failure(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, socket.gaierror) or 'dns' in type(error).__name__.lower():
            return True
        # curl_cffi sometimes wraps its resolve error without a typed cause.
        text = str(error).lower()
        if any(
            term in text
            for term in (
                'could not resolve host',
                'could not resolve proxy',
                'name or service not known',
                'temporary failure in name resolution',
                'getaddrinfo failed',
            )
        ):
            return True
        error = error.__cause__ or error.__context__ or getattr(error, 'reason', None)
        if error is not None and not isinstance(error, BaseException):
            break
    return False


def resolves(host):
    # Bound libc resolver waits in a disposable subprocess; no orphan threads.
    try:
        result = subprocess.run(
            [
                sys.executable,
                '-c',
                'import socket,sys; socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)',
                host,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def probe_network():
    independent = resolves(INDEPENDENT_HOST)
    bms = all([resolves(host) for host in BMS_HOSTS])
    ip_reachable = False
    for ip in ('1.1.1.1', '8.8.8.8'):
        try:
            with socket.create_connection((ip, 443), timeout=2):
                ip_reachable = True
                break
        except OSError:
            pass
    if not independent or not bms:
        cause = 'dns_resolution' if independent or ip_reachable else 'local_networking_suspected'
    else:
        cause = 'unknown_transient_failure'
    return {
        'ready': independent and bms,
        'cause': cause,
        'independent_dns': independent,
        'bms_dns': bms,
        'direct_ip_tcp': ip_reachable,
    }


class NetworkGuard:
    def __init__(self, path, probe=probe_network, clock=time.time):
        self.path, self.probe, self.clock = Path(path), probe, clock

    def _diagnose(self):
        try:
            result = self.probe()
        except Exception:
            result = {
                'ready': False,
                'cause': 'unknown_probe_failure',
                'independent_dns': False,
                'bms_dns': False,
                'direct_ip_tcp': False,
            }
        logging.warning(
            'BMS network diagnosis: cause=%s independent_domain=%s independent_dns=%s bms_dns=%s direct_ip_tcp=%s; diagnosis is indicative, not proof',
            result['cause'],
            INDEPENDENT_HOST,
            result['independent_dns'],
            result['bms_dns'],
            result['direct_ip_tcp'],
        )
        return result

    def request(self, call, *args, **kwargs):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # One transaction serializes requests and probes across both processes.
        with closing(sqlite3.connect(self.path, timeout=120)) as db:
            db.execute(
                'CREATE TABLE IF NOT EXISTS network_pause(id INTEGER PRIMARY KEY,paused INTEGER,next_probe REAL)'
            )
            db.execute('INSERT OR IGNORE INTO network_pause VALUES(1,0,0)')
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            paused, due = db.execute(
                'SELECT paused,next_probe FROM network_pause WHERE id=1'
            ).fetchone()
            if paused:
                if self.clock() < due:
                    db.commit()
                    raise DNSPaused('BMS DNS recovery pending')
                status = self._diagnose()
                if not status['ready']:
                    db.execute(
                        'UPDATE network_pause SET next_probe=? WHERE id=1', (self.clock() + 30,)
                    )
                    db.commit()
                    raise DNSPaused('BMS DNS recovery pending')
                db.execute('UPDATE network_pause SET paused=0,next_probe=0 WHERE id=1')
                logging.info(
                    'BMS DNS recovered: independent and both BMS domains resolve; normal checks resuming'
                )
            try:
                result = call(*args, **kwargs)
            except Exception as error:
                if not is_dns_failure(error):
                    db.commit()
                    raise
                db.execute(
                    'UPDATE network_pause SET paused=1,next_probe=? WHERE id=1',
                    (self.clock() + 30,),
                )
                self._diagnose()
                db.commit()
                logging.warning(
                    'BMS DNS failure: current batch stopped; listing and seat requests paused until recovery'
                )
                raise DNSPaused('BMS DNS failure; batch stopped') from None
            db.commit()
            return result
