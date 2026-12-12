"""Loopback-only settings and per-printer monitor controls."""
import json
import re
import threading
import time
import webbrowser
from urllib.parse import unquote

from . import android_camera, anomalies, live_camera, model_reference, pages
from .discovery import discover
from .http_policy import MonitorServer, RequestError, WebHandler, json_object, allowed_fetch, single_header
from .private_files import read_photo
from .session import MonitorSession
from .fleet import Fleet
from .slack_bot import deliver_bot, save_token

HTML = "text/html; charset=utf-8"


class Handler(WebHandler):
    preview_slots = threading.BoundedSemaphore(2)
    reference_lock = threading.Lock()

    @property
    def session(self):
        if self.slot == 1:
            return self.server.session
        fleet = getattr(self.server, "fleet", None)
        return fleet.sessions.get(self.slot) if fleet else None

    def reply(self, status, data, mime="application/json"):
        if mime == "application/json":
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_bytes(status, data, mime)

    def local_host(self):
        port = self.server.server_port
        return single_header(self.headers, "Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def reply_status(self, *, view_camera=False):
        session = self.session
        state = session.snapshot(view_camera=view_camera)
        if fleet := getattr(self.server, "fleet", None):
            state["printers"] = fleet.summary()
            state["slot"] = self.slot
            state["unavailable_slots"] = sorted(fleet.failures)
        versions = []
        for name in (model_reference.DB, model_reference.AUTO_DB):
            if name == model_reference.AUTO_DB and (state["auto_reference"] or {}).get("state") != "ready":
                continue
            try:
                versions.append(f"{name}:{(session.args.output / name).stat().st_mtime_ns}")
            except FileNotFoundError:
                pass
        state["reference_version"] = "|".join(versions) or None
        return self.reply(200, state)

    def do_GET(self):
        if not self.local_host():
            return self.reply(403, {})
        if self.session is None:
            return self.reply(404, {})
        if self.path == "/":
            return self.reply(200, pages.dashboard(owner=True), HTML)
        if self.path in ("/settings", "/slack-bot"):
            return self.reply(200, pages.settings(), HTML)
        if not allowed_fetch(self.headers):
            return self.reply(403, {})
        if self.path in pages.PUBLIC_ASSETS | pages.OWNER_ASSETS:
            return self.reply(200, *pages.asset(self.path))
        if self.path == android_camera.SETTINGS_PATH:
            return self.reply(200, self.session.android_camera.settings())
        if self.path == android_camera.FRAME_PATH:
            status, frame = self.session.android_camera.get_frame()
            self.connection.settimeout(5)
            try:
                return self.reply(status, frame or b"", "image/jpeg" if frame else "text/plain")
            except OSError:
                return
        if self.path == model_reference.PREVIEW_URL:
            if not self.preview_slots.acquire(blocking=False):
                return self.reply(503, {})
            try:
                return self.reply_print_preview()
            except (OSError, ValueError):
                return
            finally:
                self.preview_slots.release()
        if self.path == "/reference/current":
            session = self.session
            with session.lock:
                progress = session.print_progress
            return self.reply(200, model_reference.dashboard_view(session.args.output, progress))
        if self.path == "/reference":
            return self.reply(200, {"reference": model_reference.lookup(self.session.args.output)})
        if self.path == "/status":
            return self.reply_status()
        if self.path == live_camera.VIEW_STATUS_PATH:
            return self.reply_status(view_camera=True)
        if self.path == "/history":
            session = self.session
            with session.lock:
                history = session.history
            now = int(time.time())
            return self.reply(200, {"id": history.id, "end": now, "readings": history.snapshot(now, extended=True)})
        if self.path.startswith("/inspection-events/"):
            return self.inspection_event()
        if self.path == "/anomalies":
            return self.reply(200, pages.shell("異常検知の写真", anomalies.gallery(self.session.args.output)), HTML)
        if self.path.startswith("/anomalies/"):
            return self.anomaly_photo(self.path.removeprefix("/anomalies/"))
        if self.path.startswith("/camera/"):
            return self.stream_camera()
        if self.path == "/favicon.ico":
            return self.reply(204, b"", "image/x-icon")
        self.reply(404, {})

    def anomaly_photo(self, name):
        if not anomalies.PHOTO_NAME.fullmatch(name):
            return self.reply(404, {})
        output = self.session.args.output
        path = output / "anomalies" / name
        try:
            if not path.exists():
                path, _ = anomalies.evidence(output).get(name, (None, ""))
            if path is None:
                return self.reply(404, {})
            data = read_photo(output, path)
        except OSError:
            return self.reply(404, {})
        return self.reply(200, data, "image/jpeg")

    def stream_camera(self):
        live = self.session.live
        if live is None or live.snapshot().get("url") != self.path:
            return self.reply(404, {})
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=a1frame")
        self.end_headers()
        self.connection.settimeout(10)
        try:
            for frame in live.frames(self.path, cancelled=lambda: not live.view_active(self.path)):
                if not live.view_active(self.path):
                    break
                self.wfile.write(f"--a1frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode())
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
            self.wfile.write(b"--a1frame--\r\n")
        except OSError:
            pass  # The viewer disconnected or stopped reading.
        return

    def reply_print_preview(self):
        session = self.session
        output = session.args.output
        with session.lock:
            progress = session.print_progress
        key = model_reference.preview_identity(output, progress)
        payload = model_reference.dashboard_preview(output, progress)
        with session.lock:
            current = session.print_progress
        if key != model_reference.preview_identity(output, current):
            return self.reply(409, {})
        self.connection.settimeout(10)
        envelope = b'{"key":"' + key.encode("ascii") + b'","preview":' + payload + b"}"
        return self.reply(200, envelope, "application/json; charset=utf-8")

    def inspection_event(self):
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403, {})
        match = re.fullmatch(r"/inspection-events/([0-9]{1,12})/([a-z_]+)(?:/([0-9-]+\.jpg))?(?:/(photo|android-photo))?", self.path)
        if not match:
            return self.reply(404, {})
        stamp, kind, key, image = match.groups()
        if kind not in anomalies.DETAIL_EVENTS or (key and not anomalies.PHOTO_NAME.fullmatch(key)):
            return self.reply(404, {})
        session = self.session
        with session.lock:
            history = session.history
        events = [event for event in history.events(int(time.time())) if event["time"] == int(stamp)
                  and event["kind"] == kind and event.get("inspection") == key]
        if len(events) != 1:
            return self.reply(404, {})
        try:
            record = anomalies.find_inspection(session.args.output, events[0])
            if record is None:
                return self.reply(404, {})
            if image:
                photo = anomalies.inspection_file(session.args.output, record, android=image == "android-photo")
                return self.reply(200, read_photo(session.args.output, photo), "image/jpeg") if photo else self.reply(404, {})
            photo = anomalies.inspection_file(session.args.output, record)
            android_photo = anomalies.inspection_file(session.args.output, record, android=True)
        except FileNotFoundError:
            return self.reply(404, {})
        except OSError:
            return self.reply(503, {})
        detail = {key: record[key] for key in ("verdict", "reason", "error", "frames", "sharpness",
                                                "model_reference", "camera_views", "retaken", "action_status") if key in record}
        if photo is not None:
            detail["photo_url"] = self.path + "/photo"
        if android_photo is not None:
            detail["android_photo_url"] = self.path + "/android-photo"
        return self.reply(200, detail)

    def do_POST(self):
        if not self.local_host():
            return self.reply(403, {})
        try:
            self.require_post("http://" + self.headers["Host"])
            if self.session is None:
                raise RequestError(404)
            with self.request_body(self.reference_lock) as body:
                if self.path == "/reference":
                    return self.upload_reference(body)
                return self.apply_settings(json_object(body))
        except RequestError as err:
            return self.reply(err.status, {"error": str(err)})
        except ValueError as err:
            return self.reply(400, {"error": str(err)})
        except RuntimeError as err:
            return self.reply(409, {"error": str(err)})
        except OSError:
            return self.reply(500, {"error": "設定を保存できません。保存先を確認してください。"})

    def upload_reference(self, body):
        plate = self.headers.get("X-Reference-Plate", "1")
        if not re.fullmatch("[0-9]{1,3}", plate):
            raise RequestError(400, "プレート番号を確認してください。")
        job = unquote(self.headers.get("X-Reference-Job", ""))
        info = model_reference.register(self.session.args.output, body, job, int(plate),
                                        bed_mm=self.session.printer.bed_mm)
        return self.reply(200, {"reference": info})

    def apply_settings(self, data):
        session = self.session
        path = self.path
        if path in ("/discover", "/stop", "/reference/clear", "/slack-bot/test") and data:
            raise RequestError()
        if path == "/discover":
            return self.discover_printers()
        if path == "/reference/clear":
            with self.reference_lock:
                (session.args.output / model_reference.DB).unlink(missing_ok=True)
            return self.reply(200, {"reference": None})
        if path == android_camera.SETTINGS_PATH:
            return self.reply(200, session.android_camera.configure(data.get("url")))
        if path == "/slack-events":
            return self.reply(200, {"notifications": session.update_notifications(data.get("notifications"))})
        if path == "/slack-bot":
            return self.reply(200, {"bot": save_token(data.get("token"))})
        if path == "/slack-bot/test":
            link = deliver_bot(f"{session.printer.name} 造形監視Botの接続テストです。")
            return self.reply(200, {"permalink": link})
        if path == "/ai-settings":
            session.update_ai_settings(data)
            return self.reply(200, {})
        if path == "/slack-delivery":
            session.update_slack_delivery(data)
            return self.reply(200, {})
        if path == "/ai-detection":
            session.update_ai_detection(data.get("ai_enabled"))
        elif path == live_camera.SETTINGS_PATH:
            session.update_builtin_camera(data.get("builtin_camera_enabled"))
        elif path == "/printers":
            if not hasattr(self.server, "fleet"):
                raise RequestError(404)
            slot = self.server.fleet.start(None, data)
            return self.reply(201, {"slot": slot})
        elif path == "/start":
            if hasattr(self.server, "fleet"):
                self.server.fleet.start(self.slot, data)
            else:
                session.start(data)
        elif path == "/stop":
            session.stop()
        else:
            raise RequestError(404)
        return self.reply_status()

    def discover_printers(self):
        if not self.server.discovery_lock.acquire(blocking=False):
            raise RequestError(409, "別の画面で検索中です。少し待って再検索してください。")
        try:
            printers = discover()
        except OSError:
            raise RequestError(503, "LAN検索を開始できません。ネットワークへのアクセスを確認してください。") from None
        finally:
            self.server.discovery_lock.release()
        return self.reply(200, {"printers": printers})


def serve(args, run_check, make_tls, check_login, interval, watch=None, camera=None, burst_size=8):
    fleet = Fleet(args, run_check, make_tls, check_login, interval, watch, camera, burst_size,
                  factory=MonitorSession)
    with MonitorServer(("127.0.0.1", args.port), Handler) as server:
        server.fleet = fleet
        server.session = fleet.sessions[1]
        server.discovery_lock = threading.Lock()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"造形監視  {url}", flush=True)
        fleet.start_services()
        if not args.service and not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        finally:
            fleet.close()
