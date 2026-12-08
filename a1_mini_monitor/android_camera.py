"""Share on-demand Android JPEGs between viewers and inspections."""
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from io import BytesIO
from ipaddress import IPv4Address, IPv4Network
import json
import re
import socket
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image

FRAME_PATH = "/android-camera.jpg"
SETTINGS_PATH = "/android-camera/settings"
SCRIPT_PATH = "/android-camera.js"
SNAPSHOT_PATH = "/snapshot"
MAX_JPEG = 4 * 1024 * 1024
FETCH_TIMEOUT = 3
FRAME_INTERVAL = 1
MAX_RETRY = 15
VIEW_WINDOW = 8
LAN_NETWORKS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def parse_source(url):
    """Accept exactly one fixed snapshot route on a literal private IPv4 address."""
    if url == "":
        return None
    match = None
    if isinstance(url, str):
        match = re.fullmatch(r"http://([0-9.]{7,15}):([0-9]{1,5})" + SNAPSHOT_PATH, url)
    if match:
        host, port = match[1], int(match[2])
        try:
            address = IPv4Address(host)
        except ValueError:
            address = None
        if address is not None and 1024 <= port <= 65535 and any(address in network for network in LAN_NETWORKS):
            return str(address), port
    raise ValueError("http://<AndroidのLAN内IPv4アドレス>:<ポート>/snapshot を入力してください。")


def _interrupt(connection_socket):
    try:
        connection_socket.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def fetch_frame(source, *, interface=None):
    # One deadline covers the full response, including a peer that drips bytes.
    deadline = time.monotonic() + FETCH_TIMEOUT
    conn = HTTPConnection(*source, timeout=FETCH_TIMEOUT)
    timer = None
    try:
        if interface:
            if not hasattr(socket, "SO_BINDTODEVICE"):
                raise OSError("Camera interface binding is unavailable")
            conn.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            conn.sock.settimeout(FETCH_TIMEOUT)
            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
            conn.sock.connect(source)
        else:
            conn.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        timer = threading.Timer(remaining, _interrupt, args=(conn.sock,))
        timer.daemon = True
        timer.start()
        conn.request("GET", SNAPSHOT_PATH, headers={"Accept": "image/jpeg", "Connection": "close"})
        with conn.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "image/jpeg":
                raise ValueError("Invalid camera response")
            length = response.length
            if length is not None and length > MAX_JPEG:
                raise ValueError("Camera frame too large")
            frame = response.read(MAX_JPEG + 1)
        if time.monotonic() >= deadline or len(frame) > MAX_JPEG or (length is not None and len(frame) != length):
            raise ValueError("Camera frame outside limits")
        with Image.open(BytesIO(frame), formats=["JPEG"]) as image:
            if max(image.size) > 2560 or image.width * image.height > 2560 * 1440:
                raise ValueError("Camera frame dimensions too large")
            image.load()
        return frame
    finally:
        if timer:
            timer.cancel()
        conn.close()


class AndroidCamera:
    def __init__(self, output, *, interface=None):
        self.path = output / "android-camera.json"
        self.interface = interface
        self.changed = threading.Condition()
        self._source = None
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                self._source = parse_source(stored.get("url"))
        except (OSError, ValueError):
            pass  # A missing or unreadable optional camera never blocks the printer.
        self._frame = None
        self._state = 202
        self._demand_until = 0
        self._revision = 0
        self._closed = False
        self._inspection = None

    def settings(self):
        with self.changed:
            url = self._format_source(self._source)
            return {"url": url}

    @staticmethod
    def _format_source(source):
        if source is None:
            return ""
        host, port = source
        return f"http://{host}:{port}{SNAPSHOT_PATH}"

    def configure(self, url):
        source = parse_source(url.strip() if isinstance(url, str) else url)
        settings = {"url": self._format_source(source)}
        with self.changed:
            if source is None:
                self.path.unlink(missing_ok=True)
            elif source == self._source:
                return settings
            else:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp = None
                try:
                    with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as file:
                        tmp = Path(file.name)
                        json.dump(settings, file)
                    tmp.replace(self.path)
                finally:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
            self._source = source
            self._revision += 1
            self._frame, self._state = None, 202
            self.changed.notify_all()
            return settings

    def get_frame(self):
        with self.changed:
            if self._source is None:
                return 404, None
            if time.monotonic() >= self._demand_until:
                self._frame, self._state = None, 202
            self._demand_until = time.monotonic() + VIEW_WINDOW
            self.changed.notify_all()
            return self._state, self._frame

    @contextmanager
    def inspection(self, cancelled):
        # A capture owns its frames only for this burst, on this configuration.
        with self.changed:
            capture = (_InspectionCapture(self, cancelled)
                       if self._source is not None and not self._closed and not cancelled() else None)
            self._inspection = capture
        try:
            yield capture
        finally:
            with self.changed:
                if self._inspection is capture:
                    self._inspection = None
                    self.changed.notify_all()

    def run(self):
        retry = 2
        next_fetch = 0
        revision = -1
        last_digest = None
        while True:
            with self.changed:
                if self._closed:
                    return
                if revision != self._revision:
                    revision = self._revision
                    next_fetch, retry = 0, 2
                    last_digest = None
                now = time.monotonic()
                capture = self._inspection
                target = capture.pending(now) if capture is not None else None
                viewing = now < self._demand_until
                if self._source is None or not (viewing or target is not None):
                    self._frame, self._state = None, 202
                    self.changed.wait()
                    continue
                if now < next_fetch:
                    demand = self._demand_until if viewing else target + FETCH_TIMEOUT
                    self.changed.wait(min(next_fetch, demand) - now)
                    continue
                source = self._source
                started = now
            try:
                frame = fetch_frame(source, interface=self.interface)
            except (OSError, ValueError, HTTPException, SyntaxError, Image.DecompressionBombError):
                frame = None
            digest = sha256(frame).digest() if frame is not None else None
            with self.changed:
                if revision != self._revision or self._closed:
                    continue
                self._frame, self._state = frame, 200 if frame is not None else 503
                finished = time.monotonic()
                # /snapshot can return the same cached JPEG without a capture timestamp.
                # Leave the request pending so the next frame can still match before the deadline.
                if (target is not None and capture is self._inspection
                        and (digest is None or digest != last_digest)):
                    capture.deliver(target, started, finished, frame)
                if digest is not None:
                    last_digest = digest
                self.changed.notify_all()
                delay = FRAME_INTERVAL if frame is not None else retry
                retry = 2 if frame is not None else min(MAX_RETRY, retry * 2)
                next_fetch = finished + delay

    def close(self):
        with self.changed:
            self._closed = True
            self.changed.notify_all()


class _InspectionCapture:
    def __init__(self, camera, cancelled):
        self.camera = camera
        self.cancelled = cancelled
        self.revision = camera._revision
        self.target = None
        self.attempted = None
        self.frame = None

    def active(self):
        return (self.camera._inspection is self and self.camera._revision == self.revision
                and not self.camera._closed and not self.cancelled())

    def select(self, received_at):
        with self.camera.changed:
            self.target = received_at
            if self.frame is not None:
                started, finished, _ = self.frame
                if not self._matches(started, finished):
                    self.frame = None
            self.camera.changed.notify_all()

    def _matches(self, started, finished):
        # With no exposure timestamp, bound both ends of the snapshot request.
        return self.target - FETCH_TIMEOUT <= started <= finished <= self.target + FETCH_TIMEOUT

    def pending(self, now):
        if (self.active() and self.target is not None and self.target != self.attempted
                and self.frame is None and now < self.target + FETCH_TIMEOUT):
            return self.target
        return None

    def deliver(self, target, started, finished, frame):
        self.attempted = target
        if self.active() and frame is not None and self._matches(started, finished):
            self.frame = (started, finished, frame)

    def wait(self):
        with self.camera.changed:
            while self.pending(time.monotonic()) is not None:
                left = self.target + FETCH_TIMEOUT - time.monotonic()
                self.camera.changed.wait(max(0, min(left, 0.1)))

    def jpeg(self):
        with self.camera.changed:
            return self.frame[2] if self.frame is not None and self.active() else None
