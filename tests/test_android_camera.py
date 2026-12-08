from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from a1_mini_monitor import android_camera
from a1_mini_monitor.live_camera import LiveCamera
from a1_mini_monitor.tailnet_viewer import Viewer
from a1_mini_monitor.webui import Handler, MonitorSession

CAMERA_URL = "http://192.168.0.20:8080/snapshot"


def jpeg(color):
    buffer = BytesIO()
    Image.new("RGB", (160, 90), color).save(buffer, format="JPEG")
    return buffer.getvalue()


@contextmanager
def running_server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class SnapshotStub(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        status, headers, body = self.server.result
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        try:
            self.end_headers()
            for chunk in body:
                self.wfile.write(chunk)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class AndroidCameraTests(unittest.TestCase):
    def test_saved_camera_settings_are_optional_and_private(self):
        with tempfile.TemporaryDirectory() as work:
            output = Path(work)
            camera = android_camera.AndroidCamera(output)
            self.assertEqual(camera.get_frame(), (404, None))
            self.assertEqual(camera.configure(CAMERA_URL), {"url": CAMERA_URL})
            self.assertEqual(camera.path.stat().st_mode & 0o777, 0o600)
            camera = android_camera.AndroidCamera(output)
            self.assertEqual(camera.settings(), {"url": CAMERA_URL})
            self.assertEqual(camera.get_frame(), (202, None))
            self.assertEqual(camera.configure(""), {"url": ""})
            self.assertFalse(camera.path.exists())
            camera.path.write_text("invalid")
            self.assertEqual(android_camera.AndroidCamera(output).get_frame(), (404, None))

    def test_camera_accepts_only_private_ipv4_http_snapshot(self):
        self.assertEqual(android_camera.parse_source(CAMERA_URL), ("192.168.0.20", 8080))
        for url in (None, "http://localhost:8080/snapshot", "http://127.0.0.1:8080/snapshot",
                    "http://203.0.113.20:8080/snapshot", "http://169.254.1.20:8080/snapshot",
                    "http://[::1]:8080/snapshot", "http://192.168.0.20:80/snapshot",
                    "http://192.168.0.20:8080/settings", CAMERA_URL + "#",
                    CAMERA_URL + "?foo=bar", CAMERA_URL.replace("http:", "https:"),
                    CAMERA_URL.replace("://", "://user@")):
            with self.subTest(url=url), self.assertRaises(ValueError):
                android_camera.parse_source(url)

    def test_snapshot_rejects_redirects_wrong_type_and_oversized_or_invalid_frames(self):
        with running_server(SnapshotStub) as upstream, patch.object(android_camera, "MAX_JPEG", 2048):
            upstream.paths = []
            frame = jpeg("blue")
            image_headers = {"Content-Type": "image/jpeg"}
            upstream.result = 200, image_headers, [frame]
            self.assertEqual(android_camera.fetch_frame(upstream.server_address), frame)
            for result in (
                (302, {"Location": "/example"}, []),
                (200, {"Content-Type": "text/html"}, [frame]),
                (200, {**image_headers, "Content-Length": "2049"}, []),
                (200, image_headers, [b"X" * 2049]),
                (200, image_headers, [b"invalid"]),
                (200, image_headers, [jpeg("black")[:-30]]),
                (200, {**image_headers, "Content-Length": str(len(frame) + 1)}, [frame]),
            ):
                upstream.result = result
                with self.assertRaises((ValueError, OSError)):
                    android_camera.fetch_frame(upstream.server_address)
            self.assertEqual(upstream.paths, ["/snapshot"] * 8)

    def test_snapshot_deadline_applies_to_slow_progress(self):
        def slow_body():
            for _ in range(20):
                time.sleep(0.04)
                yield b"x"

        with running_server(SnapshotStub) as upstream, patch.object(android_camera, "FETCH_TIMEOUT", 0.15):
            upstream.paths = []
            upstream.result = 200, {"Content-Type": "image/jpeg"}, slow_body()
            start = time.monotonic()
            with self.assertRaises((ValueError, OSError)):
                android_camera.fetch_frame(upstream.server_address)
            self.assertLess(time.monotonic() - start, 0.65)

    @unittest.skipUnless(hasattr(socket, "SO_BINDTODEVICE"), "Linux interface binding")
    def test_snapshot_can_bind_to_a_camera_interface(self):
        bindings = []
        setsockopt = socket.socket.setsockopt

        def record_binding(sock, level, option, value):
            if (level, option) == (socket.SOL_SOCKET, socket.SO_BINDTODEVICE):
                bindings.append(value)
            else:
                setsockopt(sock, level, option, value)

        with running_server(SnapshotStub) as upstream:
            upstream.paths = []
            frame = jpeg("blue")
            upstream.result = 200, {"Content-Type": "image/jpeg"}, [frame]
            with patch.object(socket.socket, "setsockopt", record_binding):
                self.assertEqual(android_camera.fetch_frame(upstream.server_address, interface="camera0"), frame)
            self.assertEqual(bindings, [b"camera0\0"])
            self.assertEqual(upstream.paths, ["/snapshot"])

    def test_inflight_frame_from_previous_inspection_is_not_reused(self):
        with tempfile.TemporaryDirectory() as work:
            camera = android_camera.AndroidCamera(Path(work))
            camera.configure(CAMERA_URL)
            old_frame, new_frame = jpeg("red"), jpeg("blue")
            started, release = threading.Event(), threading.Event()

            def previous_frame(*args, **kwargs):
                started.set()
                release.wait(2)
                return old_frame

            def fetch(*args, **kwargs):
                return previous_frame() if not started.is_set() else new_frame

            worker = threading.Thread(target=camera.run, daemon=True)
            with (patch.object(android_camera, "fetch_frame", side_effect=fetch) as request,
                  patch.object(android_camera, "FRAME_INTERVAL", 0.01)):
                worker.start()
                try:
                    with camera.inspection(lambda: False) as first:
                        first.select(time.monotonic())
                        self.assertTrue(started.wait(2))
                    with camera.inspection(lambda: False) as second:
                        second.select(time.monotonic())
                        release.set()
                        second.wait()
                        self.assertEqual(second.jpeg(), new_frame)
                    self.assertEqual(request.call_count, 2)
                finally:
                    release.set()
                    camera.close()
                    worker.join(2)

    def test_cancel_during_android_wait_releases_inspection(self):
        with tempfile.TemporaryDirectory() as work:
            camera = android_camera.AndroidCamera(Path(work))
            camera.configure(CAMERA_URL)
            cancelled, started, release = [threading.Event() for _ in range(3)]

            def fetch(*args, **kwargs):
                started.set()
                release.wait(2)
                return jpeg("blue")

            worker = threading.Thread(target=camera.run, daemon=True)
            with patch.object(android_camera, "fetch_frame", side_effect=fetch):
                worker.start()
                try:
                    with camera.inspection(cancelled.is_set) as capture:
                        capture.select(time.monotonic())
                        self.assertTrue(started.wait(2))
                        cancelled.set()
                        capture.wait()
                        self.assertIsNone(capture.jpeg())
                finally:
                    release.set()
                    camera.close()
                    worker.join(2)

    def test_cached_jpeg_from_viewing_is_not_counted_as_a_new_snapshot(self):
        with tempfile.TemporaryDirectory() as work:
            camera = android_camera.AndroidCamera(Path(work))
            camera.configure(CAMERA_URL)
            frame = jpeg("blue")
            camera.get_frame()
            worker = threading.Thread(target=camera.run, daemon=True)
            with (patch.object(android_camera, "fetch_frame", return_value=frame),
                  patch.object(android_camera, "FETCH_TIMEOUT", 0.2),
                  patch.object(android_camera, "FRAME_INTERVAL", 0.05)):
                worker.start()
                try:
                    with camera.changed:
                        self.assertTrue(camera.changed.wait_for(lambda: camera.get_frame()[0] == 200, timeout=2))
                    with camera.inspection(lambda: False) as capture:
                        capture.select(time.monotonic())
                        capture.wait()
                        self.assertIsNone(capture.jpeg())
                    self.assertEqual(camera.get_frame(), (200, frame))
                finally:
                    camera.close()
                    worker.join(2)

    def test_viewer_keeps_printer_camera_during_android_outage_and_recovery(self):
        with (tempfile.TemporaryDirectory() as work, running_server(Handler) as monitor,
              running_server(Viewer) as viewer, patch("a1_mini_monitor.tailnet_viewer.MONITOR_PORT", monitor.server_port)):
            session = MonitorSession(SimpleNamespace(output=Path(work)), Mock(), Mock(), Mock(), 600)
            monitor.session = session
            viewer.owner = "owner@example.test"
            viewer.origin = f"http://127.0.0.1:{viewer.server_port}"
            viewer.allowed_hosts = {viewer.origin.removeprefix("http://")}
            frame_url = android_camera.FRAME_PATH
            settings_url = android_camera.SETTINGS_PATH
            owner = {"Tailscale-User-Login": viewer.owner}
            editor = {**owner, "Content-Type": "application/json", "Origin": viewer.origin}
            built_in, external = jpeg("red"), jpeg("blue")

            def request(path, method="GET", headers=None, body=None, limit=None):
                connection = HTTPConnection(*viewer.server_address, timeout=2)
                try:
                    connection.request(method, path, body, headers or {})
                    response = connection.getresponse()
                    return response.status, response.read(limit)
                finally:
                    connection.close()

            def wait_for_status(expected):
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    status, body = request(frame_url)
                    if status == expected:
                        return body
                    time.sleep(0.05)
                self.fail(f"Android endpoint did not return HTTP {expected}")

            session.live = live = LiveCamera()
            session.save_settings("192.0.2.1", "DEMO", session.prefs, True)
            session.phase, session.print_progress = "waiting", {"state": "RUNNING", "percent": 35}
            live.set_printer_state("RUNNING")
            with live.condition:
                live.photo, live.received_at = built_in, 123
            worker = threading.Thread(target=session.android_camera.run, daemon=True)
            source_available = threading.Event()
            source_available.set()

            def camera_reply(_, *, interface):
                self.assertIsNone(interface)
                if source_available.is_set():
                    return external
                raise ConnectionError()

            with patch.object(android_camera, "fetch_frame", side_effect=camera_reply) as fetch:
                worker.start()
                try:
                    self.assertEqual(request(frame_url)[0], 404)
                    self.assertEqual(request(settings_url)[0], 403)
                    payload = json.dumps({"url": CAMERA_URL})
                    self.assertEqual(request(settings_url, "POST", {"Content-Type": "application/json",
                                     "Origin": viewer.origin}, payload)[0], 403)
                    self.assertEqual(request(settings_url, "POST", {**editor, "Origin": "http://example.test"},
                                             payload)[0], 403)
                    self.assertEqual(request(settings_url, "POST", editor, payload)[0], 200)
                    self.assertEqual(json.loads(request(settings_url, headers=owner)[1]), {"url": CAMERA_URL})
                    fetch.assert_not_called()
                    self.assertEqual(request(frame_url, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
                    self.assertEqual(request(frame_url + "?url=irrelevant")[0], 404)
                    self.assertEqual(wait_for_status(200), external)
                    page = request("/")[1].decode()
                    self.assertIn('id="androidCameraImage"', page)
                    self.assertIn('id="camera"', page)
                    status = request("/status")[1]
                    self.assertNotIn(CAMERA_URL.encode(), status)
                    self.assertEqual(json.loads(status)["print_progress"]["percent"], 35)
                    source_available.clear()
                    wait_for_status(503)
                    part_header = f"--a1frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(built_in)}\r\n\r\n"
                    printer_url = live.url
                    status, stream = request(printer_url, limit=len(part_header) + len(built_in))
                    self.assertEqual(status, 200)
                    self.assertIn(built_in, stream)
                    attempts = fetch.call_count
                    for _ in range(4):
                        self.assertEqual(request(frame_url)[0], 503)
                    self.assertEqual(fetch.call_count, attempts)
                    source_available.set()
                    self.assertEqual(wait_for_status(200), external)
                    self.assertEqual(request("/builtin-camera", "POST", editor, '{"builtin_camera_enabled":false}')[0], 200)
                    self.assertFalse(json.loads(request("/status")[1])["builtin_camera_enabled"])
                    self.assertEqual(request(printer_url)[0], 404)
                    self.assertEqual(request(frame_url), (200, external))
                    self.assertEqual(request(settings_url, "POST", editor, '{"url":""}')[0], 200)
                    self.assertEqual(request(frame_url)[0], 404)
                finally:
                    live.close()
                    session.android_camera.close()
                    worker.join(2)
