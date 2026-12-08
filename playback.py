import hashlib
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path


class PlaybackCancelled(Exception):
    pass


class LiveBufferExpired(Exception):
    pass


class LiveBuffer:
    def __init__(self, directory, max_bytes):
        if max_bytes < 188:
            raise ValueError("live buffer must fit at least one transport packet")
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        descriptor, path = tempfile.mkstemp(prefix="live-", suffix=".ts", dir=self.directory)
        os.fchmod(descriptor, 0o600)
        self.descriptor = descriptor
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.condition = threading.Condition()
        self.entries = deque()
        self.total_bytes = 0
        self.started_at = time.monotonic()
        self.last_timestamp = self.started_at
        self.closed = False

    def append(self, chunk):
        if not chunk:
            return
        timestamp = time.monotonic()
        with self.condition:
            if self.closed:
                return
            if len(chunk) > self.max_bytes:
                skipped = len(chunk) - self.max_bytes
                chunk = chunk[skipped:]
                self.total_bytes += skipped
            start = self.total_bytes
            end = start + len(chunk)
            offset = start % self.max_bytes
            first = min(len(chunk), self.max_bytes - offset)
            self._write(offset, chunk[:first])
            if first < len(chunk):
                self._write(0, chunk[first:])
            self.entries.append((start, end, self.last_timestamp, timestamp))
            self.total_bytes = end
            self.last_timestamp = timestamp
            oldest = max(0, self.total_bytes - self.max_bytes)
            while self.entries and self.entries[0][1] <= oldest:
                self.entries.popleft()
            if self.entries and self.entries[0][0] < oldest:
                entry_start, entry_end, time_start, time_end = self.entries[0]
                fraction = (oldest - entry_start) / max(1, entry_end - entry_start)
                self.entries[0] = (oldest, entry_end, time_start + (time_end - time_start) * fraction, time_end)
            self.condition.notify_all()

    def status(self):
        with self.condition:
            if not self.entries:
                return {"ready": False, "oldestOffset": 0, "liveOffset": 0, "availableSeconds": 0, "closed": self.closed}
            oldest_offset = max(0, self.entries[0][2] - self.started_at)
            live_offset = max(oldest_offset, self.entries[-1][3] - self.started_at)
            return {
                "ready": True,
                "oldestOffset": oldest_offset,
                "liveOffset": live_offset,
                "availableSeconds": max(0, live_offset - oldest_offset),
                "closed": self.closed,
            }

    def read_from(self, offset_seconds=None, live_latency=3, chunk_size=64 * 1024):
        with self.condition:
            while not self.entries and not self.closed:
                self.condition.wait()
            if not self.entries:
                return
            if offset_seconds is None:
                offset_seconds = max(0, self.entries[-1][3] - self.started_at - live_latency)
            target = self.started_at + max(0, offset_seconds)
            target = min(target, self.entries[-1][3])
            start = self.entries[0][0]
            for entry_start, entry_end, time_start, time_end in self.entries:
                if time_end >= target:
                    start = entry_start
                    if time_end > time_start:
                        start += int((entry_end - entry_start) * max(0, min(1, (target - time_start) / (time_end - time_start))))
                    break
            position = start + ((-start) % 188)
        while True:
            with self.condition:
                while position >= self.total_bytes and not self.closed:
                    self.condition.wait()
                oldest = max(0, self.total_bytes - self.max_bytes)
                if position < oldest:
                    raise LiveBufferExpired
                if position >= self.total_bytes and self.closed:
                    return
                available = self.total_bytes - position
                offset = position % self.max_bytes
                length = min(chunk_size, available, self.max_bytes - offset)
                chunk = os.pread(self.descriptor, length, offset)
                if not chunk:
                    if self.closed:
                        return
                    self.condition.wait(0.1)
                    continue
                position += len(chunk)
            yield chunk

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def dispose(self):
        self.close()
        try:
            os.close(self.descriptor)
        except OSError:
            pass
        self.path.unlink(missing_ok=True)

    def _write(self, offset, chunk):
        written = 0
        view = memoryview(chunk)
        while written < len(view):
            count = os.pwrite(self.descriptor, view[written:], offset + written)
            if count <= 0:
                raise OSError("live buffer write made no progress")
            written += count


class Once:
    def __init__(self, callback):
        self.callback = callback
        self.lock = threading.Lock()
        self.called = False

    def __call__(self):
        with self.lock:
            if self.called:
                return
            self.called = True
        self.callback()


class PlaybackSession:
    def __init__(self, session_id, client_id, item_id):
        self.session_id = session_id
        self.client_id = client_id
        self.item_id = item_id
        self.cancelled = threading.Event()
        self.lock = threading.RLock()
        self.upstreams = set()
        self.cleanups = []
        self.created_at = time.monotonic()

    def open_upstream(self, opener):
        with self.lock:
            if self.cancelled.is_set():
                raise PlaybackCancelled
            upstream = opener()
            self.upstreams.add(upstream)
            return upstream

    def add_cleanup(self, callback):
        with self.lock:
            if self.cancelled.is_set():
                callback()
            else:
                self.cleanups.append(callback)

    def close_upstream(self, upstream):
        with self.lock:
            self.upstreams.discard(upstream)
        upstream.close()

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            upstreams = tuple(self.upstreams)
            cleanups = tuple(self.cleanups)
            self.upstreams.clear()
            self.cleanups.clear()
        for upstream in upstreams:
            upstream.close()
        for cleanup in cleanups:
            cleanup()


class PlaybackSessionManager:
    def __init__(self, max_age=21600):
        self.lock = threading.RLock()
        self.max_age = max_age
        self.sessions = {}
        self.clients = {}
        self.generations = {}

    def create(self, client_id, item_id, session_id, generation):
        with self.lock:
            self._prune()
            if generation <= self.generations.get(client_id, 0):
                return None
            self.generations[client_id] = generation
            previous_id = self.clients.get(client_id)
            previous = self.sessions.get(previous_id)
            if previous:
                previous.cancel()
                self.sessions.pop(previous_id, None)
            session = PlaybackSession(session_id, client_id, item_id)
            self.sessions[session_id] = session
            self.clients[client_id] = session_id
            return session

    def get(self, session_id, item_id):
        with self.lock:
            self._prune()
            session = self.sessions.get(session_id)
            if not session or session.item_id != item_id or session.cancelled.is_set():
                return None
            return session

    def cancel(self, session_id, client_id=None):
        with self.lock:
            session = self.sessions.get(session_id)
            if not session or client_id is not None and session.client_id != client_id:
                return False
            session.cancel()
            self.sessions.pop(session_id, None)
            if self.clients.get(session.client_id) == session_id:
                self.clients.pop(session.client_id, None)
            return True

    def shutdown(self):
        with self.lock:
            sessions = tuple(self.sessions.values())
            self.sessions.clear()
            self.clients.clear()
            self.generations.clear()
        for session in sessions:
            session.cancel()

    def _prune(self):
        now = time.monotonic()
        expired = [session_id for session_id, session in self.sessions.items() if now - session.created_at > self.max_age]
        for session_id in expired:
            session = self.sessions.pop(session_id)
            session.cancel()
            if self.clients.get(session.client_id) == session_id:
                self.clients.pop(session.client_id, None)
                self.generations.pop(session.client_id, None)


class UpstreamRequestQueue:
    def __init__(self, limit=1):
        self.condition = threading.Condition()
        self.waiters = deque()
        self.active = {}
        self.limit = limit

    def set_limit(self, limit):
        with self.condition:
            self.limit = limit
            self.condition.notify_all()

    def acquire(self, timeout, cancelled, key, priority=0):
        ticket = object()
        deadline = time.monotonic() + timeout if timeout is not None else None
        waiter = (ticket, key, priority)
        with self.condition:
            insertion = next((index for index, queued in enumerate(self.waiters) if queued[2] > priority), len(self.waiters))
            self.waiters.insert(insertion, waiter)
            while len(self.active) >= self.limit or key in self.active.values() or self.waiters[0][0] is not ticket:
                if cancelled.is_set():
                    self.waiters.remove(waiter)
                    self.condition.notify_all()
                    return None
                if deadline is None:
                    self.condition.wait(0.25)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.waiters.remove(waiter)
                    self.condition.notify_all()
                    return None
                self.condition.wait(min(remaining, 0.25))
            self.waiters.popleft()
            if cancelled.is_set():
                self.condition.notify_all()
                return None
            self.active[ticket] = key
            self.condition.notify_all()
            return ticket

    def release(self, ticket):
        with self.condition:
            if ticket in self.active:
                self.active.pop(ticket)
                self.condition.notify_all()

    def active_count(self):
        with self.condition:
            return len(self.active)

    def has_waiting_priority(self, priority):
        with self.condition:
            return any(waiter[2] < priority for waiter in self.waiters)


class RangeCacheEntry:
    def __init__(self, key, path, total, validator, validator_header, content_type, descriptor):
        self.key = key
        self.path = path
        self.total = total
        self.validator = validator
        self.validator_header = validator_header
        self.content_type = content_type
        self.descriptor = descriptor
        self.lock = threading.RLock()
        self.intervals = []
        self.users = 1
        self.last_used = time.monotonic()

    def covers(self, start, end):
        with self.lock:
            return any(left <= start and right >= end for left, right in self.intervals)

    def write(self, offset, chunk):
        with self.lock:
            if offset < 0 or offset >= self.total:
                return
            view = memoryview(chunk)[:self.total - offset]
            written = 0
            while written < len(view):
                count = os.pwrite(self.descriptor, view[written:], offset + written)
                if count <= 0:
                    raise OSError("range cache write made no progress")
                written += count
            start = offset
            end = offset + written
            intervals = sorted([*self.intervals, (start, end)])
            merged = []
            for left, right in intervals:
                if merged and left <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                else:
                    merged.append((left, right))
            self.intervals = merged
            self.last_used = time.monotonic()

    def read(self, start, end, cancelled, chunk_size=64 * 1024):
        offset = start
        while offset < end and not cancelled.is_set():
            chunk = os.pread(self.descriptor, min(chunk_size, end - offset), offset)
            if not chunk:
                break
            offset += len(chunk)
            yield chunk


class RangeCache:
    def __init__(self, directory, max_bytes):
        self.directory = Path(directory)
        self.max_bytes = max_bytes
        self.lock = threading.RLock()
        self.entries = {}
        self.used_bytes = 0
        for path in self.directory.glob("*.range"):
            path.unlink(missing_ok=True)

    def acquire_existing(self, url):
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        with self.lock:
            entry = self.entries.get(key)
            if entry:
                with entry.lock:
                    entry.users += 1
                    entry.last_used = time.monotonic()
                return entry
            return None

    def create_or_acquire(self, url, total, validator, validator_header, content_type):
        if not total or total > self.max_bytes:
            return None
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        with self.lock:
            entry = self.entries.get(key)
            if entry:
                with entry.lock:
                    same_content = entry.total == total and (not validator or not entry.validator or entry.validator == validator) and entry.validator_header == validator_header
                    if same_content:
                        entry.users += 1
                        entry.last_used = time.monotonic()
                        return entry
                    if entry.users:
                        return None
                self._remove(entry)
            self._evict_until(total)
            if self.used_bytes + total > self.max_bytes:
                return None
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.directory.chmod(0o700)
            path = self.directory / f"{key}.range"
            descriptor = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_RDWR, 0o600)
            try:
                os.ftruncate(descriptor, total)
            except OSError:
                os.close(descriptor)
                path.unlink(missing_ok=True)
                return None
            entry = RangeCacheEntry(key, path, total, validator, validator_header, content_type, descriptor)
            self.entries[key] = entry
            self.used_bytes += total
            return entry

    def release(self, entry):
        with self.lock:
            with entry.lock:
                entry.users = max(0, entry.users - 1)
                entry.last_used = time.monotonic()

    def _evict_until(self, required):
        candidates = sorted((entry for entry in self.entries.values() if entry.users == 0), key=lambda entry: entry.last_used)
        for entry in candidates:
            if self.used_bytes + required <= self.max_bytes:
                break
            self._remove(entry)

    def _remove(self, entry):
        self.entries.pop(entry.key, None)
        self.used_bytes = max(0, self.used_bytes - entry.total)
        try:
            os.close(entry.descriptor)
        except OSError:
            pass
        entry.path.unlink(missing_ok=True)
