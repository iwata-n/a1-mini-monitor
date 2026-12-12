"""Common request boundaries for the local monitor and the Tailnet viewer."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading

from . import android_camera, live_camera, model_reference

ADMIN_POSTS = frozenset((
    "/printers", "/start", "/stop", "/discover", "/ai-detection", "/ai-settings", "/slack-events",
    "/slack-delivery", "/slack-bot", "/slack-bot/test", "/reference", "/reference/clear",
    live_camera.SETTINGS_PATH, android_camera.SETTINGS_PATH,
))
JSON_LIMIT = 2048
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


class MonitorServer(ThreadingHTTPServer):
    """Bound open connections, including live streams and slow clients."""
    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class RequestError(ValueError):
    def __init__(self, status=400, message="入力内容を確認してください。"):
        super().__init__(message)
        self.status = status


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def reject_constant(_):
    raise ValueError


def json_object(body):
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
        if not isinstance(data, dict):
            raise ValueError
        # Reject escaped lone surrogates and floating-point overflow before dispatch.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return data
    except (ValueError, RecursionError):
        raise RequestError() from None


def single_header(headers, key):
    values = headers.get_all(key, [])
    return values[0] if len(values) == 1 else None


def allowed_fetch(headers):
    # Non-browser clients may omit fetch metadata. Cross-port requests are not same-origin.
    return ("Sec-Fetch-Site" not in headers or
            single_header(headers, "Sec-Fetch-Site") in ("none", "same-origin"))


def body_size(headers, *, upload):
    mime = "application/octet-stream" if upload else "application/json"
    if not single_header(headers, "Content-Type") or headers.get_content_type() != mime:
        raise RequestError(415, "送信形式を確認してください。")
    length = single_header(headers, "Content-Length")
    if "Transfer-Encoding" in headers or not length or not re.fullmatch("[0-9]{1,9}", length):
        raise RequestError()
    if not 0 < int(length) <= (model_reference.MAX_UPLOAD if upload else JSON_LIMIT):
        if upload:
            raise RequestError(413, "3MFは96 MiBまでです。")
        raise RequestError()
    if upload and any(len(headers.get_all(key, [])) > 1 for key in ("X-Reference-Job", "X-Reference-Plate")):
        raise RequestError()
    return int(length)


class WebHandler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = "A1Monitor"
    sys_version = ""

    slot = 1
    prefix = ""

    def parse_request(self):
        if not super().parse_request():
            return False
        self.slot, self.prefix = 1, ""
        if self.path.startswith("/p/"):
            match = re.fullmatch(r"(/p/([2-8]))(/(?!/).*)", self.path)
            if not match or match[3].startswith("/p/"):
                self.send_bytes(404, b"", "text/plain")
                return False
            self.prefix, self.slot, self.path = match[1], int(match[2]), match[3]
        return True

    def end_headers(self):
        for name, value in (
            ("Cache-Control", "no-store"),
            ("X-Frame-Options", "DENY"),
            ("X-Content-Type-Options", "nosniff"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Referrer-Policy", "no-referrer"),
            ("Content-Security-Policy", CSP),
            ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
        ):
            self.send_header(name, value)
        super().end_headers()

    def send_bytes(self, status, body, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def require_post(self, origin):
        if not allowed_fetch(self.headers) or self.headers.get_all("Origin") != [origin]:
            raise RequestError(403, "同じ監視画面から操作してください。")
        if self.path not in ADMIN_POSTS:
            raise RequestError(404, "操作が見つかりません。")

    @contextmanager
    def request_body(self, upload_lock):
        upload = self.path == "/reference"
        length = body_size(self.headers, upload=upload)
        if upload and not upload_lock.acquire(blocking=False):
            raise RequestError(409, "別の3MFを解析中です。")
        try:
            try:
                body = self.rfile.read(length)
            except TimeoutError:
                raise RequestError(408, "送信がタイムアウトしました。") from None
            if len(body) != length:
                raise RequestError()
            yield body
        finally:
            if upload:
                upload_lock.release()

    def log_message(self, *args):
        # URLs may identify camera sessions or archived inspections.
        pass
