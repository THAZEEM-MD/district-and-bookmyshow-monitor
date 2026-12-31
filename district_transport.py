"""Bound District requests in a disposable process; share connectivity pauses."""

import atexit
import ctypes
import logging
import multiprocessing
import os
import pickle
import select
import socket
import sqlite3
import struct
import time
from pathlib import Path
from types import SimpleNamespace

from network_guard import is_dns_failure


class DistrictPaused(RuntimeError):
    pass


class RequestDeadline(TimeoutError):
    pass


class DistrictConnectionError(ConnectionError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def _worker(pipe):
    # A supervisor stopping the parent must not leave an orphan HTTP helper.
    parent = os.getppid()
    try:
        ctypes.CDLL(None).prctl(1, 15, 0, 0, 0)
        if os.getppid() != parent:
            return
    except (AttributeError, OSError):
        pass
    from scrapling.fetchers import Fetcher as ScraplingFetcher

    while True:
        try:
            method, url, kwargs = pipe.recv()
        except EOFError:
            return
        try:
            if method == 'probe':
                result = {}
                for label, host in [
                    ('independent_dns', 'example.com'),
                    ('district_dns', 'www.district.in'),
                    ('api_dns', 'api.edition.in'),
                ]:
                    try:
                        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                        result[label] = True
                    except OSError:
                        result[label] = False
                pipe.send(('probe', result))
                continue
            fetcher_method = 'get' if method == 'get_json' else method
            response = getattr(ScraplingFetcher, fetcher_method)(url, **kwargs)
            body = bytes(response.body)
            if len(body) > 4_000_000:
                raise ValueError('response_too_large')
            pipe.send(('response', response.status, body))
        except Exception as error:
            error_name = type(error).__name__.lower()
            if is_dns_failure(error):
                kind = 'dns'
            elif 'timeout' in error_name:
                kind = 'timeout'
            elif any(x in error_name for x in ('connection', 'connect', 'curl')):
                kind = 'connection'
            else:
                kind = 'request'
            pipe.send(('error', kind))


class DeadlineClient:
    def __init__(self, deadline=12, worker=_worker):
        self.deadline = deadline
        self.worker = worker
        self.process = None
        self.pipe = None

    def close(self):
        if self.pipe:
            self.pipe.close()
            self.pipe = None
        if self.process:
            if self.process.is_alive():
                self.process.terminate()
            self.process.join(0.5)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(0.5)
            self.process.close()
            self.process = None

    def call(self, method, url='', **kwargs):
        if self.process is None or not self.process.is_alive():
            self.close()
            ctx = multiprocessing.get_context('spawn')
            parent, child = ctx.Pipe()
            self.process = ctx.Process(target=self.worker, args=(child,), daemon=True)
            self.process.start()
            child.close()
            self.pipe = parent
        try:
            result = self._exchange((method, url, kwargs))
        except RequestDeadline:
            self.close()
            raise
        except (EOFError, BrokenPipeError, OSError):
            self.close()
            raise DistrictConnectionError('connection') from None
        if result[0] == 'error':
            raise DistrictConnectionError(result[1])
        if result[0] == 'probe':
            return result[1]
        from scrapling import Selector

        page = Selector(result[2]) if method == 'get' else None
        return SimpleNamespace(
            status=result[1],
            body=result[2],
            url=url,
            css=page.css if page else None,
        )

    def _exchange(self, request):
        # Connection.poll only waits for the first bytes, not a complete frame.
        # Nonblocking reads/writes enforce the same deadline over the entire IPC.
        fd = self.pipe.fileno()
        end = time.monotonic() + self.deadline
        os.set_blocking(fd, False)

        def ready(writing=False):
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise RequestDeadline('District request deadline exceeded')
            reads, writes, _ = select.select(
                [] if writing else [fd],
                [fd] if writing else [],
                [],
                remaining,
            )
            if not (writes if writing else reads):
                raise RequestDeadline('District request deadline exceeded')

        def read_exact(size):
            chunks = []
            while size:
                ready()
                try:
                    chunk = os.read(fd, min(size, 65536))
                except BlockingIOError:
                    continue
                if not chunk:
                    raise EOFError()
                chunks.append(chunk)
                size -= len(chunk)
            return b''.join(chunks)

        try:
            payload = pickle.dumps(request)
            frame = memoryview(struct.pack('!i', len(payload)) + payload)
            while frame:
                ready(True)
                try:
                    written = os.write(fd, frame)
                except BlockingIOError:
                    continue
                frame = frame[written:]
            size = struct.unpack('!i', read_exact(4))[0]
            if size < 0 or size > 4_100_000:
                raise OSError('Invalid helper response size')
            return pickle.loads(read_exact(size))
        finally:
            os.set_blocking(fd, True)


class DistrictGuard:
    def __init__(self, path, client, clock=time.time):
        self.path = Path(path)
        self.client = client
        self.clock = clock

    def _db(self):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        db = sqlite3.connect(self.path, timeout=5)
        db.execute(
            """CREATE TABLE IF NOT EXISTS connectivity(
                id INTEGER PRIMARY KEY, paused INTEGER, next_probe REAL,
                failures INTEGER, window REAL, reason TEXT)"""
        )
        db.execute("INSERT OR IGNORE INTO connectivity VALUES(1,0,0,0,0,'')")
        db.commit()
        return db

    def request(self, method, url, **kwargs):
        now = self.clock()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            paused, due = db.execute(
                'SELECT paused,next_probe FROM connectivity WHERE id=1'
            ).fetchone()
            if paused:
                if now < due:
                    raise DistrictPaused('District connectivity recovery pending')
                # Claim one probe across all District workers without holding a
                # database transaction during DNS/HTTP operations.
                db.execute('UPDATE connectivity SET next_probe=? WHERE id=1', (now + 30,))
            db.commit()
        if paused:
            try:
                status = self.client.call('probe')
            except (RequestDeadline, DistrictConnectionError):
                status = {}
            ready = all(
                status.get(k, False) for k in ('independent_dns', 'district_dns', 'api_dns')
            )
            logging.info(
                'District recovery probe independent_dns=%s district_dns=%s api_dns=%s',
                status.get('independent_dns'),
                status.get('district_dns'),
                status.get('api_dns'),
            )
            if not ready:
                raise DistrictPaused('District DNS recovery pending')
            with self._db() as db:
                db.execute("UPDATE connectivity SET paused=0,failures=0,reason='' WHERE id=1")
            logging.info('District connectivity probe recovered; resuming requests')
        kwargs.update(timeout=8, retries=0)
        try:
            response = self.client.call(method, url, **kwargs)
        except (RequestDeadline, DistrictConnectionError) as error:
            kind = 'deadline' if isinstance(error, RequestDeadline) else error.kind
            if kind == 'request':
                raise
            now = self.clock()
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                failures, window = db.execute(
                    'SELECT failures,window FROM connectivity WHERE id=1'
                ).fetchone()
                failures = (failures if now - window <= 120 else 0) + 1
                pause = kind == 'dns' or failures >= 2
                reason = 'dns_resolution' if kind == 'dns' else 'connectivity_stall_suspected'
                db.execute(
                    'UPDATE connectivity SET paused=?,next_probe=?,failures=?,window=?,reason=? '
                    'WHERE id=1',
                    (int(pause), now + 30 if pause else 0, failures, now, reason),
                )
            if pause:
                logging.warning(
                    'District requests paused 30s reason=%s; batch stopped; snapshots preserved',
                    reason,
                )
                raise DistrictPaused(reason) from None
            raise
        with self._db() as db:
            db.execute('UPDATE connectivity SET failures=0 WHERE id=1')
        return response


_CLIENT = DeadlineClient()
atexit.register(_CLIENT.close)
_GUARD = DistrictGuard(
    Path(__file__).resolve().parent / 'runtime' / 'district-network.sqlite3', _CLIENT
)


class Fetcher:
    @staticmethod
    def get_json(url, **kwargs):
        return _GUARD.request('get_json', url, **kwargs)

    @staticmethod
    def get(url, **kwargs):
        return _GUARD.request('get', url, **kwargs)

    @staticmethod
    def post(url, **kwargs):
        return _GUARD.request('post', url, **kwargs)
