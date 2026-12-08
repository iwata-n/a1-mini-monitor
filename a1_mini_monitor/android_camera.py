"""Fetch one shared, on-demand JPEG from a configured Android LAN camera."""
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

    def run(self):
        retry = 2
        next_fetch = 0
        revision = -1
        while True:
            with self.changed:
                if self._closed:
                    return
                if revision != self._revision:
                    revision = self._revision
                    next_fetch, retry = 0, 2
                now = time.monotonic()
                if self._source is None or now >= self._demand_until:
                    self._frame, self._state = None, 202
                    self.changed.wait()
                    continue
                if now < next_fetch:
                    self.changed.wait(min(next_fetch, self._demand_until) - now)
                    continue
                source = self._source
            try:
                frame = fetch_frame(source, interface=self.interface)
            except (OSError, ValueError, HTTPException, SyntaxError, Image.DecompressionBombError):
                frame = None
            with self.changed:
                if revision != self._revision or self._closed:
                    continue
                self._frame, self._state = frame, 200 if frame is not None else 503
                delay = FRAME_INTERVAL if frame is not None else retry
                retry = 2 if frame is not None else min(MAX_RETRY, retry * 2)
                next_fetch = time.monotonic() + delay

    def close(self):
        with self.changed:
            self._closed = True
            self.changed.notify_all()
