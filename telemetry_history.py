"""The last 24 hours of display readings for one printer, shared by all viewers."""
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from itertools import groupby, takewhile
from uuid import uuid4


class TelemetryHistory:
    WINDOW = 24 * 60 * 60
    LIVE_WINDOW = 60 * 60
    BUCKET = 10
    CHANNELS = ("nozzle", "bed", "fan_percent")
    DB = "telemetry-history.sqlite"

    def __init__(self, directory=None, printer="", now=None):
        self.printer = printer.upper()
        self.id = uuid4().hex
        self.path = directory / self.DB if directory is not None and printer else None
        self.points = {key: deque() for key in self.CHANNELS}
        self.print_events = []
        self.lock = threading.Lock()
        self.dirty = set()
        self.pending_events = []
        self.last_write = None
        self.error = ""
        if self.path and self.path.is_file():
            stamp = int(time.time() if now is None else now)
            try:
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    rows = db.execute("SELECT channel, stamp, value, stream FROM readings WHERE printer=? "
                                      "AND stamp BETWEEN ? AND ? ORDER BY stamp, stream",
                                      (self.printer, stamp - self.WINDOW, stamp))
                    for key, at, value, stream in rows:
                        if key in self.points:
                            self.points[key].append((at, value, stream))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_events'").fetchone():
                        inspection = "inspection" if self._has_inspections(db) else "NULL"
                        self.print_events.extend(db.execute(
                            f"SELECT stamp, kind, layer, total, {inspection} FROM print_events WHERE printer=? "
                            "AND stamp BETWEEN ? AND ? ORDER BY stamp, rowid",
                            (self.printer, stamp - self.WINDOW, stamp)))
            except (OSError, sqlite3.Error):
                self.error = "本体データの保存履歴を読み込めませんでした。"

    def record(self, stream, stamp, readings):
        with self.lock:
            for key, value in readings.items():
                points = self.points[key]
                while points and points[-1][0] > stamp:
                    at, _, old_stream = points.pop()
                    if self.path:
                        self.dirty.add((key, old_stream, at // self.BUCKET))
                bucket = stamp // self.BUCKET
                if points and points[-1][2] == stream and points[-1][0] // self.BUCKET == bucket:
                    # Keep the last temperature per bucket. For fan output keep the
                    # actual switch time and both ends of each constant segment.
                    if key != "fan_percent" or points[-1][0] == stamp or (
                            len(points) >= 2 and points[-2][0] // self.BUCKET == bucket
                            and points[-2][2] == stream and points[-2][1] == points[-1][1] == value):
                        points.pop()
                points.append((stamp, value, stream))
                if self.path:
                    self.dirty.add((key, stream, bucket))
            self._expire(stamp)

    def _expire(self, stamp):
        for points in self.points.values():
            while points and points[0][0] < stamp - self.WINDOW:
                points.popleft()

    def record_event(self, stamp, kind, layer, total, *, inspection=None):
        with self.lock:
            event = (stamp, kind, layer, total, inspection)
            self.print_events.append(event)
            if self.path:
                self.pending_events.append(event)
                self.pending_events = [event for event in self.pending_events if event[0] >= stamp - self.WINDOW]
            self._expire_events(stamp)

    def _expire_events(self, stamp):
        self.print_events = [event for event in self.print_events if event[0] >= stamp - self.WINDOW]

    def events(self, stamp):
        with self.lock:
            self._expire_events(stamp)
            ordered = sorted(reversed(self.print_events), key=lambda event: event[0], reverse=True)
            return [{"time": at, "kind": kind, "layer": layer, "total": total,
                     **({"inspection": inspection} if inspection else {})}
                    for at, kind, layer, total, inspection in ordered if at <= stamp]

    def snapshot(self, stamp, *, extended=False):
        window = self.WINDOW if extended else self.LIVE_WINDOW
        with self.lock:
            self._expire(stamp)
            windowed = {key: list(takewhile(lambda p: p[0] >= stamp - window, reversed(points)))
                        for key, points in self.points.items()}
        result = {}
        for key, points in windowed.items():
            trace = []
            previous = None
            readings = (p for p in reversed(points) if p[0] <= stamp)
            for at, value, stream in self._overview(readings) if extended else readings:
                if previous is not None and previous != stream:
                    trace.append((at, None))
                trace.append((at, value))
                previous = stream
            result[key] = trace
        return result

    @staticmethod
    def _overview(readings):
        # Preserve spikes and the ends of each minute without sending every raw sample.
        for (_, _, missing), group in groupby(readings, key=lambda p: (p[0] // 60, p[2], p[1] is None)):
            points = list(group)
            if not missing and len(points) > 4:
                low = min(range(len(points)), key=lambda i: points[i][1])
                high = max(range(len(points)), key=lambda i: points[i][1])
                points = [points[i] for i in sorted({0, low, high, len(points) - 1})]
            yield from points

    def expire_saved(self, now=None):
        """Continue aging out stored readings while monitoring is stopped."""
        if self.path and self.path.is_file():
            stamp = int(time.time() if now is None else now)
            try:
                with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                    self._delete_expired(db, stamp)
            except sqlite3.Error:
                self.error = "本体データの保存履歴を整理できませんでした。"

    def flush(self, force=False, now=None):
        """Checkpoint readings and print events off the MQTT callback thread."""
        if not self.path:
            return
        tick = time.monotonic()
        if not force and self.last_write is not None and tick - self.last_write < 5:
            return
        stamp = int(time.time() if now is None else now)
        with self.lock:
            if not self.dirty and not self.pending_events:
                return
            dirty, self.dirty = self.dirty, set()
            events, self.pending_events = self.pending_events, []
            dirty = {entry for entry in dirty if (entry[2] + 1) * self.BUCKET > stamp - self.WINDOW}
            first_bucket = min((b for _, _, b in dirty), default=stamp // self.BUCKET + 1)
            rows = [(self.printer, key, at, stream, value) for key, points in self.points.items()
                    for at, value, stream in takewhile(lambda p: p[0] // self.BUCKET >= first_bucket, reversed(points))
                    if at >= stamp - self.WINDOW and (key, stream, at // self.BUCKET) in dirty]
        self.last_write = tick
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS readings (printer TEXT, channel TEXT, stamp INTEGER, "
                           "stream INTEGER, value REAL, PRIMARY KEY(printer, channel, stream, stamp)) WITHOUT ROWID")
                db.execute("CREATE TABLE IF NOT EXISTS print_events (printer TEXT, stamp INTEGER, kind TEXT, layer INTEGER, total INTEGER, inspection TEXT)")
                if not self._has_inspections(db):
                    db.execute("ALTER TABLE print_events ADD COLUMN inspection TEXT")
                db.execute("CREATE INDEX IF NOT EXISTS print_events_printer_stamp ON print_events (printer, stamp)")
                db.executemany("DELETE FROM readings WHERE printer=? AND channel=? AND stream=? AND stamp>=? AND stamp<?",
                               [(self.printer, key, stream, b*self.BUCKET, (b+1)*self.BUCKET) for key, stream, b in dirty])
                db.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", rows)
                db.executemany("INSERT INTO print_events (printer, stamp, kind, layer, total, inspection) VALUES (?, ?, ?, ?, ?, ?)",
                               [(self.printer, *event) for event in events if event[0] >= stamp - self.WINDOW])
                self._delete_expired(db, stamp)
            self.error = ""
        except (OSError, sqlite3.Error):
            with self.lock:
                self.dirty.update(dirty)
                self.pending_events = [event for event in events if event[0] >= stamp - self.WINDOW] + self.pending_events
            self.error = "本体データの履歴を保存できません。Macの保存先を確認してください。"

    @staticmethod
    def _has_inspections(db):
        return any(column[1] == "inspection" for column in db.execute("PRAGMA table_info(print_events)"))

    def _delete_expired(self, db, stamp):
        db.execute("DELETE FROM readings WHERE stamp < ?", (stamp - self.WINDOW,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_events'").fetchone():
            db.execute("DELETE FROM print_events WHERE stamp < ?", (stamp - self.WINDOW,))
