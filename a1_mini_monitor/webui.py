"""Loopback-only settings and monitor controls for the A1 mini."""
import json
import re
import threading
import time
import webbrowser
from urllib.parse import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import anomalies, model_reference
from . import android_camera, live_camera
from .slack_bot import deliver_bot, save_token
from .discovery import discover
from .session import MonitorSession
from .preferences import NOTIFICATION_EVENTS
from .resources import WEB_DIR


class Handler(BaseHTTPRequestHandler):
    preview_slots = threading.BoundedSemaphore(2)

    def reply(self, status, data, mime="application/json"):
        if mime == "application/json":
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.path == android_camera.FRAME_PATH:
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(data)

    def reply_page(self, title, fragment):
        shell = (WEB_DIR / "shell.html").read_text(encoding="utf-8")
        html = shell.replace("<!--page-title-->", title).replace("<!--page-->", fragment)
        self.reply(200, html.encode(), "text/html; charset=utf-8")

    def local_host(self):
        return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}",
                                           f"localhost:{self.server.server_port}"}

    def reply_status(self, *, view_camera=False):
        session = self.server.session
        state = session.snapshot(view_camera=view_camera)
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
        if self.path in (model_reference.PREVIEW_SCRIPT, android_camera.SCRIPT_PATH):
            script = (WEB_DIR / self.path.lstrip("/")).read_bytes()
            return self.reply(200, script, "text/javascript; charset=utf-8")
        if self.path == android_camera.SETTINGS_PATH:
            return self.reply(200, self.server.session.android_camera.settings())
        if self.path == android_camera.FRAME_PATH:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            status, frame = self.server.session.android_camera.get_frame()
            self.connection.settimeout(5)
            try:
                return self.reply(status, frame or b"", "image/jpeg" if frame else "text/plain")
            except OSError:
                return
        if self.path == model_reference.PREVIEW_URL:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            if not self.preview_slots.acquire(blocking=False):
                return self.reply(503, {})
            try:
                return self.reply_print_preview()
            except (OSError, ValueError):
                return
            finally:
                self.preview_slots.release()
        if self.path == "/reference/current":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            session = self.server.session
            with session.lock:
                progress = session.print_progress
            return self.reply(200, model_reference.dashboard_view(session.args.output, progress))
        if self.path == "/reference":
            return self.reply(200, {"reference": model_reference.lookup(self.server.session.args.output)})
        if self.path in ("/", "/settings", "/slack-bot"):
            page = "monitor.html" if self.path == "/" else "settings.html"
            options = "".join(f'<label class="check"><input type="checkbox" name="notification" value="{key}">{label}</label>'
                              for key, label in NOTIFICATION_EVENTS.items())
            fragment = (WEB_DIR / page).read_text(encoding="utf-8").replace("<!--notification-options-->", options)
            if page == "monitor.html":
                fragment = fragment.replace("<!--printer-telemetry-->", (WEB_DIR / "telemetry.html").read_text(encoding="utf-8"))
                fragment = fragment.replace("<!--print-preview-->", (WEB_DIR / "print-preview.html").read_text(encoding="utf-8"))
                fragment = fragment.replace("<!--android-camera-->", (WEB_DIR / "android-camera.html").read_text(encoding="utf-8"))
            else:
                camera_settings = (WEB_DIR / "android-camera-settings.html").read_text(encoding="utf-8")
                fragment = fragment.replace("</main>", camera_settings + "</main>", 1)
            title = "造形監視" if self.path == "/" else "設定"
            return self.reply_page(title, fragment)
        if self.path == "/status":
            return self.reply_status()
        if self.path == live_camera.VIEW_STATUS_PATH:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            return self.reply_status(view_camera=True)
        if self.path == "/history":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            session = self.server.session
            with session.lock:
                history = session.history
            now = int(time.time())
            return self.reply(200, {"id": history.id, "end": now, "readings": history.snapshot(now, extended=True)})
        if self.path.startswith("/inspection-events/"):
            return self.inspection_event()
        if self.path == "/anomalies" or self.path.startswith("/anomalies/"):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            output = self.server.session.args.output
            if self.path == "/anomalies":
                return self.reply_page("異常検知の写真", anomalies.gallery(output))
            name = self.path.removeprefix("/anomalies/")
            if anomalies.PHOTO_NAME.fullmatch(name):
                path = output / "anomalies" / name
                if not path.exists():
                    path, _ = anomalies.evidence(output).get(name, (None, ""))
                if path and not path.is_symlink() and path.is_file():
                    try:
                        image = path.read_bytes()
                    except FileNotFoundError:
                        return self.reply(404, {})
                    return self.reply(200, image, "image/jpeg")
            return self.reply(404, {})
        if self.path.startswith("/camera/"):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            live = self.server.session.live
            if live is None or live.snapshot().get("url") != self.path:
                return self.reply(404, {})
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=a1frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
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
        if self.path == "/favicon.ico":
            return self.reply(204, b"", "image/x-icon")
        self.reply(404, {})

    def reply_print_preview(self):
        session = self.server.session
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
        session = self.server.session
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
                return self.reply(200, photo.read_bytes(), "image/jpeg") if photo else self.reply(404, {})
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
        if not self.local_host() or self.headers.get("Origin") != "http://" + self.headers.get("Host", ""):
            return self.reply(403, {"error": "設定画面から操作してください。"})
        if self.path == "/reference":
            if self.headers.get_content_type() != "application/octet-stream":
                return self.reply(415, {})
            lengths = self.headers.get_all("Content-Length") or []
            if (self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdecimal()
                    or len(lengths[0]) > 9 or not 0 < int(lengths[0]) <= model_reference.MAX_UPLOAD):
                return self.reply(413, {"error": "3MFは96 MiBまでです。"})
            if not self.server.reference_lock.acquire(blocking=False):
                return self.reply(409, {"error": "別の3MFを解析中です。"})
            try:
                data = self.rfile.read(int(lengths[0]))
                info = model_reference.register(self.server.session.args.output, data,
                        unquote(self.headers.get("X-Reference-Job", "")), int(self.headers.get("X-Reference-Plate", "1")))
                return self.reply(200, {"reference": info})
            except (ValueError, OSError) as err:
                return self.reply(400, {"error": str(err)})
            finally:
                self.server.reference_lock.release()
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                return self.reply(400, {"error": "入力内容を確認してください。"})
            data = json.loads(self.rfile.read(length))
            if self.path == android_camera.SETTINGS_PATH:
                url = data.get("url") if isinstance(data, dict) else None
                return self.reply(200, self.server.session.android_camera.configure(url))
            if self.path == "/reference/clear":
                with self.server.reference_lock:
                    (self.server.session.args.output / model_reference.DB).unlink(missing_ok=True)
                return self.reply(200, {"reference": None})
            if self.path == "/slack-events":
                selected = data.get("notifications") if isinstance(data, dict) else None
                return self.reply(200, {"notifications": self.server.session.update_notifications(selected)})
            if self.path in ("/ai-settings", "/slack-delivery"):
                if not isinstance(data, dict):
                    raise ValueError("設定を確認してください。")
                if self.path == "/ai-settings":
                    self.server.session.update_ai_settings(data)
                else:
                    self.server.session.update_slack_delivery(data)
                return self.reply(200, {})
            if self.path == "/ai-detection":
                enabled = data.get("ai_enabled") if isinstance(data, dict) else None
                self.server.session.update_ai_detection(enabled)
                return self.reply_status()
            if self.path == live_camera.SETTINGS_PATH:
                enabled = data.get("builtin_camera_enabled") if isinstance(data, dict) else None
                self.server.session.update_builtin_camera(enabled)
                return self.reply_status()
            if self.path == "/slack-bot":
                name = save_token(data.get("token") if isinstance(data, dict) else None)
                return self.reply(200, {"bot": name})
            if self.path == "/slack-bot/test":
                if data != {}:
                    return self.reply(400, {"error": "テスト投稿の内容は固定です。"})
                link = deliver_bot("A1 mini 造形監視Botの接続テストです。")
                return self.reply(200, {"permalink": link})
            if self.path == "/discover":
                if not self.server.discovery_lock.acquire(blocking=False):
                    return self.reply(409, {"error": "別の画面で検索中です。少し待って再検索してください。"})
                try:
                    printers = discover()
                except OSError:
                    return self.reply(503, {"error": "LAN検索を開始できません。ネットワークへのアクセスを確認してください。"})
                finally:
                    self.server.discovery_lock.release()
                return self.reply(200, {"printers": printers})
            if self.path == "/start":
                self.server.session.start(data)
            elif self.path == "/stop":
                self.server.session.stop()
            else:
                return self.reply(404, {})
        except ValueError as err:
            return self.reply(400, {"error": str(err)})
        except RuntimeError as err:
            return self.reply(409, {"error": str(err)})
        except OSError:
            return self.reply(500, {"error": "設定を保存できません。保存先を確認してください。"})
        self.reply(200, self.server.session.snapshot())

    def log_message(self, fmt, *args):
        pass  # Avoid printing a line for each status poll.


def serve(args, run_check, make_tls, check_login, interval, watch=None, camera=None, burst_size=8):
    session = MonitorSession(args, run_check, make_tls, check_login, interval, watch, camera, burst_size)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.session = session
        server.reference_lock = threading.Lock()
        server.discovery_lock = threading.Lock()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"造形監視  {url}", flush=True)
        shutdown = threading.Event()
        threading.Thread(target=session.android_camera.run, daemon=True).start()
        if args.service:
            threading.Thread(target=session.maintain, args=(shutdown,), daemon=True).start()
        if not args.service and not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        finally:
            shutdown.set()
            session.android_camera.close()
            session.stop(remember=False)
